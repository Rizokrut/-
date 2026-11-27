#!/usr/bin/env bash
set -euo pipefail

# For panels that run a shell command (Pterodactyl, ElysianNodes and similar).
# FadeHost can start the app with `python main.py` directly.

if [ ! -d ".venv" ]; then
    python3 -m venv .venv 2>/dev/null || true
fi

if [ -f ".venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
    marker=".venv/.deps-installed"
else
    marker=".deps-installed"
fi

if [ ! -f "$marker" ] || [ requirements.txt -nt "$marker" ]; then
    python -m pip install --disable-pip-version-check -r requirements.txt
    touch "$marker"
fi

exec python -u main.py
