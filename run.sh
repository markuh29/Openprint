#!/bin/sh
# Called every 15 minutes by cron or a systemd timer (Raspberry Pi / Linux).
cd "$(dirname "$0")" && exec ./venv/bin/python -m autoprint run
