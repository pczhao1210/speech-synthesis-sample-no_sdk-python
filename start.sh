#!/usr/bin/env bash
set -euo pipefail

# ensure venv exists
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi

VENV_PY="$(pwd)/.venv/bin/python"
VENV_PIP="$(pwd)/.venv/bin/pip"

# activate venv for subprocesses
source .venv/bin/activate

# install deps if missing or on demand
if [ -f "requirements.txt" ]; then
  ${VENV_PIP} install -r requirements.txt >/dev/null
fi

# delegate to main
exec ${VENV_PY} main.py "$@"
