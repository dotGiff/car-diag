#!/bin/sh
# One-time setup: Python venv + dependencies, and a vehicles/ folder.
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
"$PY" -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt
mkdir -p vehicles devlog
command -v ffmpeg >/dev/null || echo "Note: ffmpeg not found. Only needed for drive narration (brew install ffmpeg)."
echo "Done. Plug in the adapter and try: ./diag list"
