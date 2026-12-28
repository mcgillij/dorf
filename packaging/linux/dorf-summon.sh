#!/usr/bin/env bash
# Toggle the DORF prompt window from a desktop-environment global shortcut.
# Bind a shortcut to this script; see docs/release.md for examples.
set -euo pipefail
summon_file="${DORF_SUMMON_FILE:-${XDG_DATA_HOME:-$HOME/.local/share}/godot/app_userdata/DORF/dorf_summon}"
mkdir -p -- "$(dirname -- "$summon_file")"
printf 'summon\n' >"$summon_file"
