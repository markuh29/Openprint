#!/bin/sh
# Start the shop prototype on the development Mac: http://127.0.0.1:8600
set -e
cd "$(dirname "$0")/.."
VENV="$HOME/.venvs/autoprint"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q -r requirements-shop.txt
( sleep 1.5; open http://127.0.0.1:8600 ) &
exec "$VENV/bin/python" -m shop
