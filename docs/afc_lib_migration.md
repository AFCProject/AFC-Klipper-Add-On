# The afc_lib migration

AFC is moving the code that doesn't have to live in `extras/` into `afc_lib`, a
normal pip-installable Python package at `lib/`, editable-installed into Klipper's
venv. This doc explains why, what's expected to move and what stays, and the
conventions to follow when migrating another file.

## Why

Klipper only resolves a config section (`[AFC_ACE Ace_1]`, `[AFC_hub my_hub]`, and
so on) by finding a matching file directly under `klippy/extras/`, checked by
filesystem existence before any import happens. There's no way to make Klipper
load a config-bound class from a pip-installed package instead: every file that
defines `load_config`/`load_config_prefix` has to keep a real, complete
implementation in `extras/`.

What doesn't have to stay there is everything else: module-level helper
functions, protocol/connection code, shared utilities, anything a config-bound
class uses internally but never constructs through `load_config`. Moving that
into `afc_lib` means it can be organized into as many focused modules as makes
sense, since nothing needs to find it by exact path the way Klipper finds a
config section. It also gets real unit test coverage requirements under
`tests/lib/` the same as any other AFC code.

## What moves and what doesn't

**Stays in `extras/`, unconditionally:** any class a user's config can construct
directly, i.e. anything in a file with `load_config` or `load_config_prefix`.
This includes every unit driver with its own config section (`afcACE`,
`afcBoxTurtle`, `afcCFS`, and so on), `AFC.py` itself, and every other genuine
Klipper extra. These files are never reduced to
thin shims around an `afc_lib` class. Splitting up one of these classes itself,
if it ever happens, is a separate decision from this migration.

**Moves to `afc_lib`:**
- Module-level pure helpers with no `load_config` entry point at all (already
  done for `AFC_assist.py`, `AFC_respond.py`, `AFC_stats.py`, `AFC_unit.py`,
  and others).
- Any helper class, function, or protocol/connection code that a config-bound
  file uses internally but never constructs through `load_config`. The
  config-bound class itself stays in `extras/`; only the code around it moves.
- A unit class that another file's `load_config_prefix` picks by a config option,
  when its own file has no `load_config` or `load_config_prefix`. Klipper never looks
  that file up by name. For example, `AFC_Toolchanger.py` stays in `extras/` and imports
  `AfcKtc` from `afc_lib/unit/ktc/` or `AfcAtc` from `afc_lib/unit/atc/` based on
  `backend`. Leave the class out of its package's `__init__.py` when re-exporting it
  would make an import circular, as with `AfcAtc`.

## Splitting up a large config-bound file

A config-bound file staying in `extras/` doesn't mean the whole file has to
stay a single monolith. If one is large enough to be hard to navigate, look
for a cohesive chunk of it, a related set of methods and the state they
share, that could reasonably be its own module, and move just that chunk into
`afc_lib`, leaving the config-bound class to delegate to it.

For example, `AFC_functions.py` defines `load_config` and has to stay in
`extras/`, but its calibration logic (cutter calibration, STN unload
calibration, STN calibration, button calibration, along with the
`*_calibration_*` state those methods use) is a self-contained concern inside
that one large class. That's a candidate to pull out into its own set of
files under `afc_lib/functions/calibration/` (or wherever fits once it's
reviewed), with `afcFunction` keeping only the handful of entry points that
need to stay reachable from `extras/AFC_functions.py` and delegating the rest.

This is judgment, not a mechanical rule: the split only helps if the
extracted chunk is genuinely cohesive and the config-bound class ends up
easier to read for having delegated it, not harder to follow for having its
logic spread across two files. When in doubt, don't split it; a file being
long isn't by itself a reason to move code out of `extras/`.

## Where things go once they're in `afc_lib`

- Code shared across the whole project lives in its own top-level package
  under `afc_lib/` (`afc_lib/stats/`, `afc_lib/assist/`, `afc_lib/prompt/`,
  `afc_lib/utils/`, `afc_lib/moonraker/`, `afc_lib/sensors/`,
  `afc_lib/toolchanger/`).
- `afc_lib/utils/` is itself split into `common.py` (`ERROR_STR`),
  `types.py` (`AFCGcmd`), `config.py`, `logger.py`, `print_metadata.py`,
  and `strings.py`. Split any shared package the same way once it stops
  being one cohesive concern.
- Code specific to one unit driver lives under `afc_lib/unit/<unit_name>/`,
  nested under the shared `afcUnit` base class rather than as a sibling
  top-level package. For example, `AFC_ACE.py`/`AFC_ACE2.py`'s wire protocol,
  serial discovery, and connection code lives under `afc_lib/unit/ace/`, split
  further by whatever's logical for that unit, in ACE's case by protocol
  version (`v1/`, `v2/`), each with its own `protocol.py`, `discovery.py`,
  `errors.py`, `reactor_utils.py`, and `connection.py`, plus a shared `ui.py`.
  Apply the same per-unit placement when another unit driver's internals get
  migrated.
- Every package gets an `__init__.py` re-exporting its public names, following
  the pattern already used by `afc_lib/unit/__init__.py`,
  `afc_lib/assist/__init__.py`, and the rest.

## Splitting up an already-moved `afc_lib` module

The same judgment call applies inside `afc_lib` itself: a module can
outgrow being one file after it's already moved there. This is how the
old `AFC_utils.py`, moved wholesale into `afc_lib` as one module, ended up
split into `afc_lib/moonraker/client.py`,
`afc_lib/sensors/{endstop,runout,switch}.py`, and
`afc_lib/utils/{common,types,config,logger,print_metadata,strings}.py`.

This is an extraction, not a rename: the original file still exists
afterward as a smaller file instead of disappearing, so git's rename
detection won't link it to the new files the way `git mv` would.
`git log --follow` on a new sibling file only shows the commit that
created it; the shared pre-split history stays under whichever file
didn't get renamed away. If that matters for a given split, move the
file first with `git mv`, then trim it down in a separate
commit, instead of doing both in one commit.

## How a single-file move works

For a file with no `load_config` entry point at all (a straight 1:1 move, not a
split):

1. `git mv extras/AFC_X.py lib/src/afc_lib/<package>/x.py` to preserve git history
   through a clean rename, plus the matching `git mv` for its test file into
   `tests/lib/<package>/test_x.py`.
2. Add or update `lib/src/afc_lib/<package>/__init__.py` to re-export the moved
   names.
3. Update every real caller's import, in both `extras/*.py` and `tests/*.py`,
   including import-guard error messages (`ERROR_STR.format(import_lib=...)`)
   and any `monkeypatch.setattr(...)` or `sys.modules[...]` string target that
   references the old module path.
4. Re-stage anything edited after the `git mv`: a rename stages cleanly, but a
   content edit made afterward does not auto-stage on top of it.

## How a split works

When a config-bound file's internals are being carved out (like `AFC_ACE.py` and
`AFC_ACE2.py` were), there's no single rename to make. Instead:

1. Identify exactly which module-level functions, classes, and constants are
   never referenced by `load_config`/`load_config_prefix` itself, only used
   internally by the class that is. Those are the move candidates; the
   config-bound class and its `load_config_prefix` never move.
2. Group the moved code logically (by protocol version, by concern, whatever
   fits that unit) under `afc_lib/unit/<unit_name>/`, carrying over any
   third-party attribution comments that travel with the code they describe.
3. Update the config-bound file's imports to pull the moved names from their
   new `afc_lib` location, keeping whatever import-guard idiom that file
   already uses.
4. Split the matching test classes into new files mirroring the new package
   layout, rather than leaving them in the original test file or lumping them
   into one new file; this project's "one test class per method" convention
   still applies.
5. Sweep every other caller, shared test fixture module, and
   `monkeypatch`/`sys.modules` target across the repo for the moved names, not
   just the two files being split.

## Verifying a move

Whether it's a single-file move or a split, before it's done:

- `pip install -e lib -q` to pick up the new/changed package layout.
- `python -m pytest tests/ --ignore=tests/installer -q` exits 0 with no
  failures.
- `python -m pytest tests/installer -q` exits 0 too; the installer's tests use
  synthetic fixture filenames unrelated to the real `extras/` contents, so they
  only need updating if the installer's own file-linking logic changes.
- Branch coverage (`--cov-branch`) for the moved code matches its pre-move
  baseline, with no new gaps introduced by the move itself.
- `git status --short` shows a clean rename (or, for a split, the expected set
  of new/modified/deleted files) with nothing left unstaged.

## What this migration is not

This isn't a project to shrink `extras/` for its own sake, and it isn't a plan
to split every large config-bound file. Most files in `extras/` are real
Klipper config sections and stay exactly where they are, fully implemented,
with no `afc_lib` counterpart. The migration only ever touches code that a
user's `.cfg` can never directly reference.
