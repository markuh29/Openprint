#!/bin/sh
# Local test on the development Mac: fake orders -> layout -> PDF + preview. Nothing is printed.
#   tools/demo.sh          10 test orders
#   tools/demo.sh 25       25 test orders
# Deletes the previous test data first: ./data and the local folder (orders, shop accounts, photos to import).
set -e
cd "$(dirname "$0")/.."
grep -q '^backend = "dryrun"' config.toml || { echo "Abbruch: backend in config.toml ist nicht dryrun"; exit 1; }

VENV="$HOME/.venvs/autoprint"   # outside Synology/Google Drive on purpose
if [ ! -x "$VENV/bin/python" ]; then
  echo "Python-Umgebung einrichten (einmalig) ..."
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q -r requirements.txt
fi
PY="$VENV/bin/python"

rm -rf data "$HOME/.local/share/autoprint"
"$PY" tools/make_test_orders.py --count "${1:-10}"
echo
"$PY" -m autoprint run --force
echo
"$PY" -m autoprint status
echo
echo "Ausgabe:"
ls -1 data/batches/*/*
open data/status/letzter_batch.png data/batches/*/*.pdf 2>/dev/null || true
