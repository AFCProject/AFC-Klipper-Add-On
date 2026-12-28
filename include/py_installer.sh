#!/usr/bin/env bash
# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Finds a Python 3.8+ interpreter and hands over to the Python installer (installer/).

afc_python_ok() {
  # True if "$1" runs and is Python 3.8 or newer.
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1
}

afc_short_takes_next() {
  # True if the short flag word "$1" ends in a flag whose value is the next argument.
  local rest="${1#-}" flag
  while [ -n "${rest}" ]; do
    flag="${rest:0:1}"
    rest="${rest:1}"
    case "${flag}" in
      [akmnsbpy]) [ -z "${rest}" ]; return ;;
      [thu]) ;;
      *) return 1 ;;
    esac
  done
  return 1
}

afc_find_python() {
  # Prints the interpreter to use: the -y directory's python, then the Klipper venv, then
  # python3, then python (K1 OS only has /usr/bin/python). Returns 1 if none is 3.8+.
  local venv="" opt candidate
  local short=()
  # getopts can't read the long flags, so drop them first, with the word after each unless
  # that is another flag. A short flag keeps its value even when that starts with --.
  # The long flags are the LONG_FLAGS table in installer/cli.py. This reads none of them, so
  # a value there must not start with -. Keep the two in step: a test in
  # tests/installer/test_entrypoint_shims.py runs every row of that table through this loop.
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --) break ;;
      --?*)
        case "${2-}" in
          -*|"") ;;
          *) shift ;;
        esac
        ;;
      -?*)
        short+=("$1")
        if afc_short_takes_next "$1" && [ "$#" -gt 1 ]; then
          shift
          short+=("$1")
        fi
        ;;
      *) short+=("$1") ;;
    esac
    shift
  done
  set -- "${short[@]}"
  OPTIND=1
  while getopts ":a:k:s:m:n:b:p:y:tuh" opt; do
    if [ "${opt}" == "y" ]; then
      venv="${OPTARG}"
    fi
  done
  OPTIND=1
  for candidate in "${venv:+${venv}/python}" "${HOME}/klippy-env/bin/python" python3 python; do
    [ -n "${candidate}" ] || continue
    if command -v "${candidate}" >/dev/null 2>&1 && afc_python_ok "${candidate}"; then
      command -v "${candidate}"
      return 0
    fi
  done
  return 1
}

afc_exec_python_installer() {
  # Usage: afc_exec_python_installer <install|update|u1> <script dir> <script path> [args...]
  local command="$1" script_dir="$2" script_path="$3" python
  shift 3
  if ! python="$(afc_find_python "$@")"; then
    echo "Python 3.8 or newer was not found. Install it or point -y at the Klipper venv bin directory."
    exit 1
  fi
  export AFC_PROG="${script_path}"
  export AFC_SHIM="${script_dir}/$(basename "${script_path}")"
  export PYTHONPATH="${script_dir}${PYTHONPATH:+:${PYTHONPATH}}"
  exec "${python}" -m installer "${command}" "$@"
}
