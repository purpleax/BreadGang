#!/bin/sh
# Default: run the web UI, which also runs the scheduled checks.
# RUN_ONCE=1: one command-line check (plus downloads, or a list with DRY_RUN=1), then exit.
set -e
if [ "${RUN_ONCE:-0}" = "1" ]; then
  exec python /app/sync.py
fi
exec python /app/app.py
