#!/bin/sh
# Opens the printer PC interface in the browser (Ctrl+C stops it).
# Raspberry Pi without a screen: ./ui.sh --host 0.0.0.0 --no-browser, then http://<pi>:8700 (no login!)
cd "$(dirname "$0")" && exec ./venv/bin/python -m autoprint ui "$@"
