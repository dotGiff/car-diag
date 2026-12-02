#!/bin/sh
# One-time setup on macOS or Linux: Python venv + dependencies, and a vehicles/ folder.
# Windows: use setup.ps1 instead (see README "Platforms").
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
"$PY" -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt
mkdir -p vehicles devlog
case "$(uname -s)" in
  Darwin)
    command -v ffmpeg >/dev/null || echo "Note: ffmpeg not found. Only needed for drive narration (brew install ffmpeg)." ;;
  Linux)
    command -v ffmpeg >/dev/null || echo "Note: ffmpeg not found. Only needed for drive narration (sudo apt install ffmpeg)."
    command -v spd-say >/dev/null || command -v espeak-ng >/dev/null || command -v espeak >/dev/null \
      || echo "Note: no speech engine. leak_hunt speaks its hits: sudo apt install espeak-ng"
    if ! id -nG | tr ' ' '\n' | grep -qx dialout; then
      echo "Note: to open the USB adapter (/dev/ttyUSB*) without sudo: sudo usermod -aG dialout \$USER, then log out and back in."
    fi ;;
esac
echo "Optional (HEIC photo conversion off macOS): .venv/bin/pip install -r requirements-optional.txt"
echo "Done. Plug in the adapter and try: ./diag list"
