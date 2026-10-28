#!/bin/sh
# Runs the sync, then sleeps INTERVAL_SECONDS (default 6 hours) and repeats.
# Set RUN_ONCE=1 to do a single pass and exit (handy for testing).
INTERVAL="${INTERVAL_SECONDS:-21600}"
while true; do
  echo "[entrypoint] $(date -u +%FT%TZ) starting sync"
  python /app/sync.py
  rc=$?
  echo "[entrypoint] sync finished with exit code $rc"
  if [ "$RUN_ONCE" = "1" ]; then
    exit "$rc"
  fi
  echo "[entrypoint] sleeping ${INTERVAL}s"
  sleep "$INTERVAL"
done
