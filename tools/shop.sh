#!/bin/sh
# Start the shop prototype on the development Mac: http://127.0.0.1:8600
# The admin needs no login here (dev mode). To try the login: tools/shop.sh --login
set -e
cd "$(dirname "$0")/.."
VENV="$HOME/.venvs/autoprint"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q -r requirements-shop.txt
( sleep 1.5; open http://127.0.0.1:8600 ) &
if [ "$1" = "--login" ]; then exec "$VENV/bin/python" -m shop; fi
exec "$VENV/bin/python" -m shop dev
