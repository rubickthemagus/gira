#!/bin/sh
# Thin wrapper. The gate itself is Python so that it runs identically on Windows,
# where this shell script cannot.
exec python3 "$(dirname "$0")/check_clean.py" "$@"
