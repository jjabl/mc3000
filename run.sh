#!/bin/sh
# Start the MC3000 app. First run creates a virtualenv. Pass --sim to try it without the charger.
cd "$(dirname "$0")" || exit 1
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt; } || exit 1
exec .venv/bin/python -m mc3000.app "$@"
